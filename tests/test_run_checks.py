"""The CLI and the library refuse the same run options, before any request (#698)."""

from __future__ import annotations

import shlex
from unittest.mock import AsyncMock, patch

import pytest

import pywrkr
from pywrkr.config import Scenario, ScenarioStep
from pywrkr.distributed import check_worker_target
from pywrkr.exit_codes import EXIT_USAGE
from pywrkr.main import _FLAGS, _build_parser, _parse_and_validate_args
from pywrkr.run_checks import check_request_options
from pywrkr.traffic_profiles import parse_traffic_profile

URL = "http://127.0.0.1:9/"
PUSH = "http://127.0.0.1:9/push"


def _scenario():
    return Scenario(name="s", steps=[ScenarioStep(path="/", name="home")])


# (library options, the same on the command line, a part of the message). A name in
# braces is the option as each side calls it.
REFUSED = [
    # The combinations of the issue.
    ({"users": 2, "duration": None}, "-u 2", "{users} requires {duration}"),
    (
        {"users": 4, "ramp_up": 5, "duration": 0.5},
        "-u 4 --ramp-up 5 -d 0.5",
        "{ramp_up} (5",
    ),
    (
        {"num_requests": 5, "duration": None, "rate": 20, "rate_ramp": 50},
        "-n 5 --rate 20 --rate-ramp 50",
        "{rate_ramp} requires {duration}",
    ),
    ({"export_interval": 2}, "--export-interval 2", "{export_interval} needs somewhere"),
    (
        {"prom_remote_write": "foo"},
        "--prom-remote-write foo",
        "Invalid URL scheme in {prom_remote_write}",
    ),
    # The other rules between options.
    ({"ramp_up": 10}, "--ramp-up 10", "must be less than {duration}"),
    ({"users": 2, "num_requests": 5}, "-u 2 -n 5", "{users} cannot be combined with"),
    ({"rate_ramp": 50}, "--rate-ramp 50 -d 10", "{rate_ramp} requires {rate}"),
    ({"fail_on_rate": 90}, "--fail-on-rate 90", "{fail_on_rate} requires {rate}"),
    (
        {"traffic_profile": "sine"},
        "--traffic-profile sine -d 10",
        "{traffic_profile} requires {rate}",
    ),
    (
        {"traffic_profile": "sine", "rate": 5, "duration": None, "num_requests": 5},
        "--traffic-profile sine --rate 5 -n 5",
        "{traffic_profile} requires {duration}",
    ),
    (
        {"traffic_profile": "sine", "rate": 5, "rate_ramp": 9},
        "--traffic-profile sine --rate 5 --rate-ramp 9 -d 10",
        "{traffic_profile} cannot be combined with {rate_ramp}",
    ),
    (
        {"prom_remote_write": PUSH, "export_interval": 0.2},
        f"--prom-remote-write {PUSH} --export-interval 0.2",
        "{export_interval} must be finite and at least 1s",
    ),
    (
        {"prom_remote_write": "http://"},
        "--prom-remote-write http://",
        "{prom_remote_write} needs a host",
    ),
    (
        {"prom_remote_write": "http://h:99999/"},
        "--prom-remote-write http://h:99999/",
        "{prom_remote_write} has an invalid port",
    ),
    (
        {"thresholds": ["step:home p95 < 1s"]},
        "--threshold 'step:home p95 < 1s'",
        "needs {scenario}",
    ),
    # A request that HTTP cannot send (#729).
    ({"method": "GE T"}, "-m 'GE T'", "{method} must be one word"),
    ({"method": ""}, "-m ''", "{method} must be one word"),
    ({"headers": {"a b": "x"}}, "-H 'a b: x'", "a header name must be ASCII letters"),
    ({"headers": {"": "x"}}, "-H ': x'", "a header name must be ASCII letters"),
    ({"headers": {"\u00e9": "x"}}, "-H '\u00e9: x'", "a header name must be ASCII letters"),
    ({"headers": {"a": "x\ry"}}, "-H 'a: x\ry'", "may not contain CR, LF or NUL"),
    # Single values.
    ({"connections": 0}, "-c 0", "{connections} must be"),
    ({"threads": 0}, "-t 0", "{threads} must be"),
    ({"users": 0}, "-u 0 -d 1", "{users} must be"),
    ({"num_requests": 0}, "-n 0", "{num_requests} must be"),
    ({"duration": 0}, "-d 0", "{duration} must be"),
    ({"max_response_bytes": 0}, "--max-response-bytes 0", "{max_response_bytes} must be"),
    ({"timeout_sec": 0}, "--timeout 0", "{timeout_sec} must be"),
    ({"ramp_up": -1}, "--ramp-up -1", "{ramp_up} must be"),
    ({"think_time": -1}, "--think-time -1", "{think_time} must be"),
    ({"think_time_jitter": 2}, "--think-jitter 2", "{think_time_jitter} must be"),
    ({"rate": 0}, "--rate 0", "{rate} must be"),
    ({"rate": 5, "rate_ramp": 0}, "--rate 5 --rate-ramp 0 -d 10", "{rate_ramp} must be"),
    ({"rate": 5, "fail_on_rate": 101}, "--rate 5 --fail-on-rate 101", "{fail_on_rate} must be"),
]


def _library(options):
    """Run through the library with the load engine replaced; return its config."""
    options = dict(options)
    if isinstance(options.get("traffic_profile"), str):
        options["traffic_profile"] = parse_traffic_profile(options["traffic_profile"])
    engine = AsyncMock(side_effect=InterruptedError)  # the run would start here
    with (
        patch.object(pywrkr.api, "run_benchmark", engine),
        patch.object(pywrkr.api, "run_user_simulation", engine),
    ):
        with pytest.raises(InterruptedError):
            pywrkr.run(URL, **options)
    return engine.call_args.args[0]


@pytest.mark.parametrize(("options", "argv", "message"), REFUSED, ids=[row[1] for row in REFUSED])
def test_both_refuse_it(options, argv, message, capsys):
    with pytest.raises(ValueError) as error:
        _library(options)
    assert message.format_map({name: name for name in _FLAGS}) in str(error.value)

    parser = _build_parser()
    with pytest.raises(SystemExit) as stopped:
        _parse_and_validate_args(parser, parser.parse_args([URL, *shlex.split(argv)]))
    assert stopped.value.code == EXIT_USAGE
    assert message.format_map(_FLAGS) in capsys.readouterr().err


@pytest.mark.parametrize(
    ("options", "argv"),
    [
        ({}, ""),
        ({"max_response_bytes": 32}, "--max-response-bytes 32"),
        ({"num_requests": 5, "duration": None}, "-n 5"),
        ({"users": 4, "ramp_up": 5, "duration": 6}, "-u 4 --ramp-up 5 -d 6"),
        ({"rate": 20, "rate_ramp": 50, "duration": 5}, "--rate 20 --rate-ramp 50 -d 5"),
        ({"rate": 20, "fail_on_rate": 100}, "--rate 20 --fail-on-rate 100"),
        ({"traffic_profile": "sine", "rate": 5}, "--traffic-profile sine --rate 5 -d 10"),
        (
            {"prom_remote_write": PUSH, "export_interval": 1},
            f"--prom-remote-write {PUSH} --export-interval 1",
        ),
    ],
)
def test_both_accept_it(options, argv):
    parser = _build_parser()
    config, _ = _parse_and_validate_args(parser, parser.parse_args([URL, *shlex.split(argv)]))
    from_library = _library(options)
    for field in options:
        if field != "traffic_profile":
            assert getattr(from_library, field) == getattr(config, field)


@pytest.mark.parametrize(
    "field",
    ["timeout_sec", "connections", "threads", "ramp_up", "think_time", "think_time_jitter"],
)
@pytest.mark.parametrize("mode", [{}, {"users": 3}, {"duration": None, "num_requests": 20}])
def test_none_is_refused_where_a_value_is_needed(field, mode):
    """The command line always has a value; ``timeout_sec=None`` crashed every worker (#734)."""
    with pytest.raises(ValueError, match=f"^{field} must be .* got None"):
        _library({**mode, field: None})


@pytest.mark.parametrize("limit", [None, -1, 1.5, True, float("inf"), "32"])
def test_response_limit_must_be_a_positive_integer(limit):
    with pytest.raises(ValueError, match="max_response_bytes"):
        _library({"max_response_bytes": limit})
    with pytest.raises(ValueError, match="max_response_bytes"):
        check_worker_target(pywrkr.Config(url=URL, max_response_bytes=limit))


def test_a_config_object_is_checked_too():
    with pytest.raises(ValueError, match="users requires duration"):
        pywrkr.run(pywrkr.Config(url=URL, users=2, duration=None))


@pytest.mark.parametrize(
    "cookies",
    [
        pytest.param(None, id="null"),
        pytest.param({}, id="empty-mapping"),
        pytest.param({"FAKE_COOKIE": "FAKE_VALUE"}, id="mapping"),
        pytest.param("FAKE_COOKIE=FAKE_VALUE", id="string"),
        pytest.param(("FAKE_COOKIE=FAKE_VALUE",), id="tuple"),
        pytest.param([123], id="non-string-entry"),
        pytest.param(["FAKE_COOKIE"], id="missing-separator"),
        pytest.param(["=FAKE_VALUE"], id="empty-name"),
        pytest.param(["FAKE_COOKIE invalid=FAKE_VALUE"], id="invalid-name"),
        pytest.param([" FAKE_COOKIE=FAKE_VALUE"], id="leading-name-space"),
        pytest.param(["FAKE_COOKIE=FAKE_VALUE; =other"], id="invalid-second-pair"),
        pytest.param(["FAKE_COOKIE\r\n=FAKE_VALUE"], id="line-break-in-name"),
        pytest.param(["FAKE_COOKIE=FAKE_VALUE\r\n"], id="line-break-in-value"),
        pytest.param(["FAKE_COOKIE=FAKE_VALUE\0"], id="nul"),
        pytest.param(["FAKE_COOKIE=FAKE_VALUE\t"], id="tab"),
        pytest.param(["FAKE_COOKIE=FAKE_VALUE\x7f"], id="del"),
        pytest.param(["FAKE_COOKIE=FAKE_VALUE\x85"], id="nel"),
    ],
)
def test_request_options_refuse_invalid_cookies_without_echoing_them(cookies):
    with pytest.raises(ValueError, match="cookies") as error:
        check_request_options(pywrkr.Config(url=URL, cookies=cookies))
    assert "FAKE_COOKIE" not in str(error.value)
    assert "FAKE_VALUE" not in str(error.value)


def test_request_options_accept_cookie_pairs_without_rewriting_them():
    config = pywrkr.Config(url=URL, cookies=["a=", "token=abc==", "a=1; b=2"])
    check_request_options(config)
    assert config.cookies == ["a=", "token=abc==", "a=1; b=2"]


def test_the_library_refuses_invalid_cookies_before_starting_the_run():
    with pytest.raises(ValueError, match="cookies"):
        _library({"cookies": ["=FAKE_VALUE"]})


def test_a_worker_refuses_invalid_cookies_from_its_master():
    config = pywrkr.Config(url=URL, cookies=["FAKE_COOKIE invalid=FAKE_VALUE"])
    with pytest.raises(ValueError, match="cookies from master") as error:
        check_worker_target(config)
    assert "FAKE_COOKIE" not in str(error.value)
    assert "FAKE_VALUE" not in str(error.value)


def test_a_step_threshold_must_name_a_step():
    good = {"scenario": _scenario(), "thresholds": ["step:home p95 < 1s"]}
    assert _library(good).thresholds[0].step == "home"
    with pytest.raises(ValueError, match="'hom'. Known steps: 'home'"):
        _library({**good, "thresholds": ["step:hom p95 < 1s"]})


def test_a_missing_opentelemetry_package_is_found_before_the_run(capsys):
    with patch("pywrkr.reporting.OTEL_AVAILABLE", False):
        with pytest.raises(ValueError, match="otel_endpoint requires the OpenTelemetry"):
            _library({"otel_endpoint": PUSH})
        parser = _build_parser()
        with pytest.raises(SystemExit):
            _parse_and_validate_args(parser, parser.parse_args([URL, "--otel-endpoint", PUSH]))
    assert "--otel-endpoint requires the OpenTelemetry" in capsys.readouterr().err


def test_an_endpoint_never_shows_its_credentials():
    with pytest.raises(ValueError) as error:
        _library({"prom_remote_write": "ftp://user:hunter2@h/"})
    assert "hunter2" not in str(error.value)


def test_every_option_that_a_rule_names_has_a_flag():
    """A field without an entry would show the library's name on the command line."""
    known = {flag for action in _build_parser()._actions for flag in action.option_strings}
    for field, flag in _FLAGS.items():
        assert flag.split(" (")[0] in known, field
        assert field in pywrkr.Config.__dataclass_fields__


def _run_config(**options):
    """The config that a run of ``Config(**options)`` starts with."""
    engine = AsyncMock(side_effect=InterruptedError)
    with patch.object(pywrkr.api, "run_benchmark", engine), pytest.raises(InterruptedError):
        pywrkr.run(pywrkr.Config(url=URL, **options))
    return engine.call_args.args[0]


def test_threshold_strings_in_a_config_are_parsed():
    """They used to end the whole run in an AttributeError (#702)."""
    parsed = pywrkr.parse_threshold("rps > 5")
    given = ["p95 < 1s", parsed]
    thresholds = _run_config(thresholds=given).thresholds
    assert thresholds == [pywrkr.parse_threshold("p95 < 1s"), parsed]
    assert given == ["p95 < 1s", parsed], "the caller's list was changed"


@pytest.mark.parametrize(
    ("thresholds", "error", "message"),
    [
        (["p95 is low"], ValueError, "p95 is low"),
        (["step:home p95 < 1s"], ValueError, "needs scenario"),
        ("p95 < 1s", TypeError, "must be a list"),
        ([5], TypeError, "a string or a Threshold, got 5"),
    ],
)
def test_bad_thresholds_are_refused_before_the_run(thresholds, error, message):
    config = pywrkr.Config(url=URL, thresholds=thresholds)
    for call in (lambda: pywrkr.run(config), lambda: pywrkr.run(URL, thresholds=thresholds)):
        with pytest.raises(error, match=message):
            call()
