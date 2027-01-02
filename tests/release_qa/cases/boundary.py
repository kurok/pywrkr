"""Check the p99.99 eligibility boundary with exactly counted HTTP requests."""

import asyncio
import os
from pathlib import Path

from aiohttp import web
from fixture_helpers import BASE, check_image, read_json, run_command, serve_http


async def main() -> None:
    n = 0

    async def resp(r: web.Request) -> web.Response:
        nonlocal n
        n += 1
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", resp)
    async with serve_http(app):
        for count in [9999, 10000, 10001]:
            n = 0
            cmd = [
                "pywrkr",
                BASE + "/",
                "-n",
                str(count),
                "-c",
                "20",
                "--html-report",
                str(count) + ".html",
                "--json",
                str(count) + ".json",
            ]
            print(" ".join(cmd))
            result = await run_command(cmd, timeout=45, log=Path(f"{count}.log"))
            assert result.returncode == 0, result.output[-500:]
            assert "Traceback (most recent call last)" not in result.output
            data = read_json(f"{count}.json")
            assert data["pywrkr_version"] == os.environ["QA_VERSION"], data
            assert data["total_errors"] == 0, data
            assert ("p99.99" in data["percentiles"]) == (count >= 10000), data
            assert n == data["total_requests"] == count
            text = Path(str(count) + ".html").read_text()
            assert (">p99.99</text>" in text) == (count >= 10000)
            print("PASS", count, list(data["percentiles"]))


if __name__ == "__main__":
    check_image()
    asyncio.run(main())
