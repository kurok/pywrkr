"""Exercise every CLI option spelling directly on its parser."""

from dataclasses import dataclass

import pytest

from pywrkr.main import (
    _build_compare_parser,
    _build_har_import_parser,
    _build_openapi_import_parser,
    _build_parser,
    _build_summary_parser,
)


@dataclass(frozen=True)
class Option:
    spellings: str
    dest: str | None
    expected: object = True
    values: tuple[str, ...] = ()
    prefix: tuple[str, ...] = ()


_HELP = Option("-h --help", None)
_FAIL_ON = Option("--fail-on", "fail_on", ["p95 > +10%", "rps < -5%"])
_THRESHOLDS = Option("--threshold --th", "thresholds", ["p95 < 300ms", "error_rate < 1%"])

_MAIN = (
    Option("-c --connections", "connections", 3),
    Option("-d --duration", "duration", 2.5),
    Option("-n --num-requests", "num_requests", 7),
    Option("-t --threads", "threads", 2),
    Option("-m --method", "method", "POST"),
    Option(
        "-H --header",
        "headers",
        [("X-One", "first"), ("X-Two", "second")],
        values=("X-One: first", "X-Two: second"),
    ),
    Option("-b --body", "body", '{"key":"value"}'),
    Option("-p --post-file", "post_file", "request.json"),
    Option("-A --basic-auth", "basic_auth", "test-user:test-password"),
    Option("-C --cookie", "cookies", ["first=1", "second=2"]),
    Option("--no-session-cookies", "session_cookies", False),
    Option("--allow-partial", "allow_partial"),
    Option("--follow-redirects", "follow_redirects"),
    Option("--http2", "http2"),
    Option("-k --keepalive", "keepalive", prefix=("--no-keepalive",)),
    Option("--no-keepalive", "keepalive", False),
    Option("-l --verify-length", "verify_length"),
    Option("-v --verbosity", "verbosity", 3),
    Option("--timeout", "timeout", 4.5),
    Option("--ssl-verify", "ssl_verify"),
    Option("--allow-insecure-credentials", "allow_insecure_credentials"),
    Option("--ca-bundle", "ca_bundle", "test-ca.pem"),
    Option("--max-response-bytes", "max_response_bytes", 4096),
    Option("--no-read-body", "no_read_body"),
    Option("-R --random-param", "random_param"),
    Option("-e --csv", "csv", "percentiles.csv"),
    Option("-w --html", "html"),
    Option("--json", "json", "results.json"),
    Option("--html-report", "html_report", "report.html"),
    Option("--live", "live"),
    Option("--latency-breakdown", "latency_breakdown"),
    Option("--tag", "tags", ["job=local", "profile=smoke"]),
    Option("--otel-endpoint", "otel_endpoint", "http://127.0.0.1:4318/v1/metrics"),
    Option("--prom-remote-write", "prom_remote_write", "http://127.0.0.1:9091/metrics"),
    Option("--baseline", "baseline", "baseline.json"),
    Option("--save-baseline", "save_baseline", "new-baseline.json"),
    _FAIL_ON,
    Option("--strict-config", "strict_config"),
    Option("--compare-format", "compare_format", "markdown"),
    Option("--export-interval", "export_interval", 0.25),
    _THRESHOLDS,
    Option("-u --users", "users", 5),
    Option("--ramp-up", "ramp_up", 2.5),
    Option("--think-time", "think_time", 0.2),
    Option("--think-jitter", "think_jitter", 0.25),
    Option("--rate", "rate", 40.5),
    Option("--fail-on-rate", "fail_on_rate", 90.5),
    Option("--rate-ramp", "rate_ramp", 60.5),
    Option("--traffic-profile", "traffic_profile", "sine:cycles=3,min=0.2"),
    Option("--scenario", "scenario", "scenario.json"),
    Option("--data", "data", ["users=users.csv", "items=items.json"]),
    Option("--data-strategy", "data_strategies", ["users=sequential", "items=random"]),
    Option("--autofind", "autofind"),
    Option("--max-error-rate", "max_error_rate", 0.25),
    Option("--max-p95", "max_p95", 0.5),
    Option("--step-duration", "step_duration", 4.5),
    Option("--start-users", "start_users", 3),
    Option("--max-users", "max_users", 40),
    Option("--step-multiplier", "step_multiplier", 1.5),
    Option("--url-file", "url_file", "urls.txt"),
    Option("--master", "master"),
    Option("--expect-workers", "expect_workers", 2),
    Option("--bind", "bind", "127.0.0.1"),
    Option("--port", "port", 9421),
    Option("--worker", "worker", "127.0.0.1:9421"),
    Option("--worker-wait-timeout", "worker_wait_timeout", 4.5),
    Option("--worker-secret", "worker_secret", "test-worker-secret"),
    Option("--ws-message", "ws_messages", ["first message", "second message"]),
    Option("--ws-message-interval", "ws_message_interval", 0.25),
    Option("--ws-expect-reply", "ws_expect_reply"),
    Option("--ws-reply-timeout", "ws_reply_timeout", 0.5),
    Option("--ws-subprotocol", "ws_subprotocols", ["v1", "v2"]),
    Option("--ws-ping-interval", "ws_ping_interval", 0.75),
    Option("--ws-max-message-size", "ws_max_message_size", 16384),
    Option("--ws-close-timeout", "ws_close_timeout", 0.25),
    Option("--ws-reconnect", "ws_reconnect"),
    Option("--ws-reconnect-delay", "ws_reconnect_delay", 0.5),
)

_HAR_IMPORT = (
    Option("-o --output", "output", "har-urls.txt"),
    Option("--format", "format", "url-file"),
    Option("--name", "name", "browser checkout"),
    Option("--include-static", "include_static"),
    Option("--domain", "domains", ["example.test", "assets.example.test:8080"]),
    Option("--exclude", "exclude_patterns", ["/health$", "/metrics$"]),
    Option("--include", "include_patterns", ["/catalog$", "/checkout$"]),
    Option("--skip-headers", "skip_headers", ["X-Skip", "X-Ignore"]),
    Option("--keep-header", "keep_header", ["Referer", "Origin"]),
    Option("--preserve-headers", "preserve_headers"),
    Option("--no-think-time", "no_think_time"),
    Option("--think-time-multiplier", "think_time_multiplier", 0.5),
    Option("--assert-status", "assert_status"),
)

_COMPARE = (
    _FAIL_ON,
    Option("--format", "format", "markdown"),
    Option("--strict-config", "strict_config"),
)

_SUMMARY = (
    _THRESHOLDS,
    Option("--baseline", "baseline", "baseline.json"),
    _FAIL_ON,
    Option("--title", "title", "Checkout performance"),
    Option("--target", "target", "local checkout"),
    Option("--marker", "marker"),
    Option("-o --output", "output", "summary.md"),
    Option("--github-output", "github_output", "job-outputs.txt"),
)

_OPENAPI_IMPORT = (
    Option("-o --output", "output", "openapi-urls.txt"),
    Option("--format", "format", "url-file"),
    Option("--name", "name", "checkout API"),
    Option("--method", "methods", ["GET", "POST"]),
    Option("--include", "include_patterns", ["^/catalog", "^/checkout"]),
    Option("--exclude", "exclude_patterns", ["^/admin", "^/debug"]),
    Option("--tag --tag-filter", "tags", ["public", "store"]),
    Option("--base-url", "base_url", "http://127.0.0.1:8080/api"),
    Option("--assert-status", "assert_status"),
    Option("--think-time", "think_time", 0.25),
    Option("--timeout", "timeout", 3.5),
    Option("--ssl-verify", "ssl_verify"),
    Option("--ca-bundle", "ca_bundle", "test-ca.pem"),
    Option("--allow-insecure-credentials", "allow_insecure_credentials"),
)

_COMMANDS = {
    "main": (_build_parser, {"url": "http://127.0.0.1:8080/"}, _MAIN),
    "har-import": (_build_har_import_parser, {"har_file": "recording.har"}, _HAR_IMPORT),
    "compare": (
        _build_compare_parser,
        {"baseline": "baseline.json", "current": "current.json"},
        _COMPARE,
    ),
    "summary": (_build_summary_parser, {"results": "results.json"}, _SUMMARY),
    "openapi-import": (_build_openapi_import_parser, {"spec": "openapi.yaml"}, _OPENAPI_IMPORT),
}

_OPTION_CASES = [
    pytest.param(command, spelling, option, id=f"{command}:{spelling}")
    for command, (_, _, options) in _COMMANDS.items()
    for option in (_HELP, *options)
    for spelling in option.spellings.split()
]


@pytest.mark.parametrize("command", _COMMANDS)
def test_option_inventory(command):
    build_parser, _, options = _COMMANDS[command]
    spellings = [spelling for option in (_HELP, *options) for spelling in option.spellings.split()]
    assert len(spellings) == len(set(spellings))
    assert set(spellings) == set(build_parser()._option_string_actions)


@pytest.mark.parametrize(("command", "spelling", "option"), _OPTION_CASES)
def test_option_parses(command, spelling, option, capsys):
    build_parser, positionals, _ = _COMMANDS[command]
    parser = build_parser()
    argv = list(positionals.values())

    if option.dest is None:
        with pytest.raises(SystemExit) as exc:
            parser.parse_args([*argv, spelling])
        assert exc.value.code == 0
        captured = capsys.readouterr()
        assert captured.out.startswith("usage:")
        assert spelling in captured.out
        assert captured.err == ""
        return

    expected = option.expected
    baseline = parser.parse_args([*argv, *option.prefix])
    assert getattr(baseline, option.dest) != expected
    argv.extend(option.prefix)
    if isinstance(expected, bool):
        argv.append(spelling)
    else:
        values = expected if isinstance(expected, list) else [expected]
        for value in option.values or tuple(map(str, values)):
            argv.extend((spelling, value))

    parsed = parser.parse_args(argv)
    value = getattr(parsed, option.dest)
    assert type(value) is type(expected)
    assert value == expected
    assert {dest: getattr(parsed, dest) for dest in positionals} == positionals


@pytest.mark.parametrize("command", _COMMANDS)
def test_malformed_option_exits_with_usage_error(command, capsys):
    build_parser, positionals, _ = _COMMANDS[command]
    malformed = "--unknown-option-for-contract-test"
    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args([*positionals.values(), malformed])
    assert exc.value.code == 64
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("usage:")
    assert f"unrecognized arguments: {malformed}" in captured.err
