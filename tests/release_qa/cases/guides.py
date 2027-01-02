"""Run the complete SLO examples from the manual and wiki and a passing control."""

import asyncio
import re
import shlex
from pathlib import Path

from aiohttp import web
from fixture_helpers import DOCS, WIKI, check_image, run_command, serve_http, write_json


async def main() -> None:
    n = 0

    async def handle(req: web.Request) -> web.Response:
        nonlocal n
        n += 1
        await asyncio.sleep(0.04)
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", handle)
    async with serve_http(app):
        checks = []
        for name, path, heading in [
            ("manual", DOCS / "ci.md", "## Thresholds"),
            ("wiki", WIKI / "SLO-Thresholds-for-CI.md", "## Several thresholds"),
            ("control", DOCS / "ci.md", "## Thresholds"),
        ]:
            n = 0
            section = path.read_text().split(heading + "\n", 1)[1]
            cmd = shlex.split(
                section.split("```bash\n", 1)[1].split("```", 1)[0].replace(chr(92) + "\n", " ")
            )

            def verdicts(text):
                return re.findall(r"^ +(.+?) {2,}\S+ +(PASS|FAIL) *$", text, re.M)

            expected = verdicts(section.split("```text\n", 1)[1].split("```", 1)[0])
            assert len(expected) == 4 and cmd[:6] == [
                "pywrkr",
                "http://localhost:8080/",
                "-c",
                "100",
                "-d",
                "30",
            ]
            if name == "wiki":
                assert shlex.join(cmd) == checks[0]["cmd"], "Wiki and manual commands diverged"
            if name == "control":
                cmd[cmd.index("p99 < 1us")] = "p99 < 1s"
                expected[1] = ("p99 < 1s", "PASS")
                cmd[5] = "3"
            process = await run_command(cmd, timeout=50, log=Path(name + ".log"))
            result = dict(
                name=name,
                cmd=shlex.join(cmd),
                expected=expected,
                actual=verdicts(process.output),
                exit=process.returncode,
                requests=n,
            )
            print(result, flush=True)
            checks.append(result)
            write_json("checks.json", checks)
            assert (
                result["actual"] == expected
                and process.returncode == (0 if name == "control" else 2)
                and n > 300
            ), result


if __name__ == "__main__":
    check_image()
    asyncio.run(main())
