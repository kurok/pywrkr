"""Exercise success, failure, and baseline handling for mixed-method URL files."""

import asyncio
import shlex
from pathlib import Path

from aiohttp import web
from fixture_helpers import BASE, check_image, read_json, run_command, serve_http, write_json

seen = []


def write_urls() -> None:
    Path("urls.txt").write_text(
        "# baseline and candidate routes\n"
        + BASE
        + "/fast\nPOST "
        + BASE
        + "/orders\n"
        + BASE
        + "/never\n"
    )


async def serve(req: web.Request) -> web.Response:
    seen.append((req.method, req.path))
    await req.read()
    if req.path == "/never":
        return web.Response(status=503, text="unavailable")
    if req.path == "/fast":
        await asyncio.sleep(0.003)
    elif req.path == "/orders":
        if req.method != "POST":
            return web.Response(status=405)
        await asyncio.sleep(0.003)
    return web.json_response({"ok": True, "path": req.path})


async def one(name: str, args: list[str], want: int) -> dict:
    seen.clear()
    cmd = ["pywrkr", *args]
    result = await run_command(cmd, timeout=25)
    log = result.output
    Path(f"{name}.log").write_text(
        "$ " + shlex.join(cmd) + "\nEXIT " + str(result.returncode) + "\n" + log
    )
    rec = {
        "case": name,
        "command": shlex.join(cmd),
        "expected_exit": want,
        "actual_exit": result.returncode,
        "seen": list(seen),
        "output": log,
    }
    results.append(rec)
    write_json("cases.json", results)
    assert "Traceback (most recent call last)" not in log, log[-500:]
    print(f"{name}: expected={want} actual={result.returncode} requests={len(seen)}")
    return rec


async def main() -> None:
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", serve)
    async with serve_http(app):
        write_urls()
        # Small request counts still exercise each URL in sequence.
        batch = ["--url-file", "urls.txt", "-c", "2", "-n", "12"]
        r = await one(
            "mixed_protection",
            batch + ["--json", "mixed.json", "--save-baseline", "must-not-save.json"],
            1,
        )
        assert r["actual_exit"] == 1 and not Path("must-not-save.json").exists(), (
            "all-failed endpoint should suppress baseline save"
        )
        assert r["seen"] and r["seen"][-1][1] == "/never", "expected final endpoint to fail"
        # Successful documented multi-URL baseline save, then baseline comparison.
        Path("urls.txt").write_text(
            "# two passing endpoints\n" + BASE + "/fast\nPOST " + BASE + "/orders\n"
        )
        r = await one(
            "baseline_save",
            [
                "--url-file",
                "urls.txt",
                "-c",
                "2",
                "-n",
                "20",
                "--save-baseline",
                "baseline.json",
                "--json",
                "saved.json",
                "--threshold",
                "error_rate == 0%",
            ],
            0,
        )
        assert r["actual_exit"] == 0 and Path("baseline.json").exists()
        obj = read_json("baseline.json")
        assert (
            obj.get("mode") == "multi_url"
            and obj.get("endpoint_count") == 2
            and len(obj.get("endpoints", [])) == 2
        ), "baseline JSON did not contain two multi-URL endpoints"
        r = await one(
            "baseline_compare",
            [
                "--url-file",
                "urls.txt",
                "-c",
                "2",
                "-n",
                "20",
                "--baseline",
                "baseline.json",
                "--fail-on",
                "p95 > +500%",
            ],
            0,
        )
        assert r["actual_exit"] == 0 and "PASS" in r["output"], (
            "expected clean per-URL baseline compare"
        )
        # A strict per-URL SLO must fail at code 2.
        r = await one(
            "slo_failure",
            [
                "--url-file",
                "urls.txt",
                "-c",
                "2",
                "-n",
                "12",
                "--threshold",
                "p95 < 1us",
                "--json",
                "slo.json",
            ],
            2,
        )
        assert r["actual_exit"] == 2 and "FAIL" in r["output"], "strict threshold did not fail"
        # Baseline regression built from deliberately tiny p95, still real endpoint measurements.
        current = read_json("baseline.json")

        def inflate(x):
            if isinstance(x, dict):
                for k, v in list(x.items()):
                    if k in ("p95", "p95_latency"):
                        x[k] = 1e-9
                    else:
                        inflate(v)
            elif isinstance(x, list):
                for v in x:
                    inflate(v)

        inflate(current)
        write_json("artificial-fast.json", current)
        r = await one(
            "regression_failure",
            [
                "--url-file",
                "urls.txt",
                "-c",
                "2",
                "-n",
                "12",
                "--baseline",
                "artificial-fast.json",
                "--fail-on",
                "p95 > +10%",
            ],
            3,
        )
        assert r["actual_exit"] == 3 and "[FAIL]" in r["output"], "regression gate did not fail"
        # A threshold breach still permits the documented candidate baseline save.
        r = await one(
            "threshold_save",
            [
                "--url-file",
                "urls.txt",
                "-c",
                "1",
                "-n",
                "6",
                "--threshold",
                "p95 < 1us",
                "--save-baseline",
                "threshold-candidate.json",
            ],
            2,
        )
        assert r["actual_exit"] == 2 and Path("threshold-candidate.json").exists(), (
            "threshold-only failure should still save candidate baseline"
        )
        # Invalid inline URL-file annotation must be rejected before request.
        Path("invalid.txt").write_text(BASE + "/fast # no trailing comments\n")
        r = await one("invalid_line", ["--url-file", "invalid.txt", "-c", "1", "-n", "1"], 64)
        assert r["actual_exit"] == 64 and not r["seen"], (
            "invalid URL line was not rejected pre-request"
        )


results = []


if __name__ == "__main__":
    check_image()
    asyncio.run(main())
