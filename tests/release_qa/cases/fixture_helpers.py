"""Utilities shared by the release image's standalone QA programs."""

import asyncio
import json
import os
import re
import shlex
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Any

from aiohttp import web

HOST = "127.0.0.1"
PORT = 8080
BASE = f"http://{HOST}:{PORT}"
WIKI = Path("/wiki")
DOCS = Path("/docs")


def check_image() -> None:
    """Check that the selected release and the image's intended user are running."""
    if not __debug__:
        raise RuntimeError("Release QA requires Python assertions to be enabled")
    expected = os.environ["QA_VERSION"]
    actual = version("pywrkr")
    assert actual == expected, f"pywrkr package version: expected {expected}, found {actual}"
    uid = os.getuid()
    assert uid == 10001, f"Expected container UID 10001, found {uid}"


def write_json(path: str | Path, value: Any) -> None:
    Path(path).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def wiki_snippets(page: str, language: str) -> list[str]:
    text = (WIKI / f"{page}.md").read_text(encoding="utf-8")
    return re.findall(rf"```{re.escape(language)}\n(.*?)```", text, re.S)


def batch_example() -> tuple[str, str]:
    """Treat the wiki as test data. Reject changed commands before starting a process."""
    page = "Testing-Multiple-URLs"
    urls = wiki_snippets(page, "text")[0]
    command = wiki_snippets(page, "bash")[0].strip()
    routes = [s.strip() for s in urls.splitlines() if s.strip() and not s.strip().startswith("#")]
    if routes != [
        "http://localhost:8080/",
        "http://localhost:8080/api/users",
        "POST http://localhost:8080/api/orders",
    ] or shlex.split(command) != ["pywrkr", "--url-file", "urls.txt", "-c", "50", "-d", "30"]:
        raise ValueError("Unexpected wiki batch workload")
    return urls, command


@asynccontextmanager
async def serve_http(app: web.Application) -> AsyncIterator[None]:
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, HOST, PORT).start()
        yield
    finally:
        await runner.cleanup()


@asynccontextmanager
async def child_process(args: Sequence[str]) -> AsyncIterator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            _kill(process)
            await process.communicate()


def _kill(process: asyncio.subprocess.Process) -> None:
    # The child may exit between checking its return code and sending the signal.
    with suppress(ProcessLookupError):
        process.kill()


@dataclass
class Result:
    returncode: int
    output: str


async def capture(
    process: asyncio.subprocess.Process, *, timeout: float, log: Path | None = None
) -> Result:
    """Capture both streams and preserve partial output if the child times out."""
    communicate = asyncio.create_task(process.communicate())
    try:
        out, _ = await asyncio.wait_for(asyncio.shield(communicate), timeout)
    except asyncio.CancelledError:
        _kill(process)
        await communicate
        raise
    except TimeoutError:
        _kill(process)
        out, _ = await communicate
        result = Result(124, out.decode(errors="replace") + f"\nTimed out after {timeout}s\n")
    else:
        assert process.returncode is not None
        result = Result(process.returncode, out.decode(errors="replace"))
    if log is not None:
        log.write_text(result.output, encoding="utf-8")
    return result


async def run_command(args: Sequence[str], *, timeout: float, log: Path | None = None) -> Result:
    async with child_process(args) as process:
        return await capture(process, timeout=timeout, log=log)
