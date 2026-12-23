"""An option that the chosen mode does not use is refused, not dropped (#701)."""

import asyncio
import contextlib
import io

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr.config import AutofindConfig
from pywrkr.main import _OPTION_MODES, _build_parser, _Mode, _validate_url_and_mode
from pywrkr.workers import run_autofind
from tests.test_cli_option_contract import _MAIN
from tests.test_usage_exit_code import cli

URL = "http://127.0.0.1:9/"
MODES = {
    _Mode.RUN: [URL],
    _Mode.WEBSOCKET: ["ws://127.0.0.1:9/"],
    _Mode.AUTOFIND: [URL, "--autofind"],
    _Mode.URL_FILE: ["--url-file", "urls.txt"],
    _Mode.MASTER: [URL, "--master", "--expect-workers", "2", "--bind", "127.0.0.1"],
    _Mode.WORKER: ["--worker", "127.0.0.1:9"],
}
#: Options that select a mode themselves are covered by test_two_modes.
SELECTORS = {"master", "autofind", "url_file", "worker"}


def refusal(*argv: str) -> str:
    """What the checks print for these arguments; they must exit with 64."""
    parser = _build_parser()
    args = parser.parse_args(list(argv))
    err = io.StringIO()
    with contextlib.redirect_stderr(err), pytest.raises(SystemExit) as exc:
        _validate_url_and_mode(parser, args)
    assert exc.value.code == 64
    return err.getvalue().split("error: ", 1)[1]


def test_every_option_says_which_modes_use_it():
    dests = {a.dest for a in _build_parser()._actions} - {"help"}
    assert set(_OPTION_MODES) == dests


IGNORED = [
    pytest.param(option, mode, id=f"{mode.name}:{option.spellings.split()[0]}")
    for mode in MODES
    for option in _MAIN
    if option.dest not in SELECTORS
    and mode not in _OPTION_MODES[option.dest]
    and not (option.dest == "keepalive" and option.expected is True)  # the default
]


@pytest.mark.parametrize(("option", "mode"), IGNORED)
def test_an_option_the_mode_ignores_is_named(option, mode):
    spelling = option.spellings.split()[-1]
    if isinstance(option.expected, bool):
        argv = [spelling]
    else:
        values = option.expected if isinstance(option.expected, list) else [option.expected]
        argv = [part for v in option.values or map(str, values) for part in (spelling, v)]
    message = refusal(*MODES[mode], *argv)
    assert any(name in message for name in option.spellings.split())


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([URL, "--expect-workers", "3", "-n", "9"], "--expect-workers only applies to --master"),
        ([URL, "--bind", "10.0.0.5", "--port", "9300"], "--bind, --port only apply to --master"),
        ([URL, "--port", "99999"], "--port only applies to --master"),
        ([URL, "--worker-secret", "s"], "--worker-secret only applies to --master and --worker"),
        (["--worker", "h:1", "--allow-partial"], "--allow-partial only applies to --master"),
        (["--worker", "h:1", URL], "a URL argument does not apply to --worker"),
        (["--worker", "h:1", "-c", "5", "-v", "3"], "-c/--connections, -v/--verbosity do not"),
    ],
)
def test_message(argv, expected):
    assert expected in refusal(*argv)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--worker", "h:1", "--master"], "--master cannot be combined with --worker"),
        (["--worker", "h:1", "--autofind"], "--autofind cannot be combined with --worker"),
        ([URL, "--master", "--autofind"], "--autofind cannot be combined with --master"),
        ([URL, "--master", "--url-file", "u"], "--url-file cannot be combined with --master"),
        (["--url-file", "u", "--autofind"], "--autofind cannot be combined with --url-file"),
    ],
)
def test_two_modes(argv, expected):
    assert expected in refusal(*argv)


@pytest.mark.parametrize(
    "export",
    [[], ["--export-interval", "1", "--prom-remote-write", "http://127.0.0.1:9/"]],
    ids=["no-export", "export"],
)
def test_the_master_refuses_a_live_dashboard_before_it_waits(export):
    result = cli(*MODES[_Mode.MASTER], "--port", "0", "-d", "2", "--live", *export)
    assert result.returncode == 64
    assert "--live is not supported with --master" in result.stderr
    assert "--export-interval" in result.stderr
    assert "aiting for" not in result.stdout + result.stderr


def test_the_exit_code_of_the_program():
    result = cli("--worker", "127.0.0.1:9", "--master", "--expect-workers", "2", URL)
    assert result.returncode == 64
    assert "--master cannot be combined with --worker" in result.stderr


def test_the_default_value_is_accepted():
    parser = _build_parser()
    argv = [URL, "--port", "9220", "--bind", "0.0.0.0", "--ws-close-timeout", "5"]
    _validate_url_and_mode(parser, parser.parse_args(argv))


def test_a_malformed_url_is_still_a_usage_error():
    assert "Traceback" not in refusal("http://[::1", "-n", "1")


async def _autofind_against_a_failing_server(verbosity: int) -> None:
    async def fail(request):
        return web.Response(status=500)

    app = web.Application()
    app.router.add_get("/", fail)
    async with Server(app) as server:
        await run_autofind(
            AutofindConfig(
                url=str(server.make_url("/")),
                start_users=1,
                max_users=2,
                step_duration=0.3,
                think_time=0.05,
                verbosity=verbosity,
            )
        )


@pytest.mark.parametrize(("verbosity", "logged"), [(0, False), (3, True)])
def test_autofind_steps_log_their_requests(verbosity, logged, caplog):
    with caplog.at_level("DEBUG", logger="pywrkr.requests"):
        asyncio.run(_autofind_against_a_failing_server(verbosity))
    lines = [r.getMessage() for r in caplog.records if r.name == "pywrkr.requests"]
    assert any("500" in line for line in lines) is logged
