"""Methods, header names and reconnect delays that cannot work exit 64 (#729)."""

import pytest

import pywrkr
from pywrkr.config import BenchmarkConfig, parse_scenario
from pywrkr.distributed import check_worker_target
from pywrkr.main import _build_parser, _parse_and_validate_args

URL = "http://127.0.0.1:1"
WS = "ws://127.0.0.1:1/feed"


def parse(*argv):
    parser = _build_parser()
    return _parse_and_validate_args(parser, parser.parse_args(list(argv)))[0]


def refused(capsys, *argv):
    with pytest.raises(SystemExit) as stopped:
        parse(*argv)
    assert stopped.value.code == 64
    return capsys.readouterr().err


@pytest.mark.parametrize("method", ["get", "Patch", "M-SEARCH", "x_y"])
def test_a_method_is_upper_cased(method):
    assert parse(URL, "-m", method).method == method.upper()


@pytest.mark.parametrize("target", [(URL, "--autofind"), (WS,)])
def test_a_lower_case_default_method_is_still_the_default(target):
    parser = _build_parser()
    _parse_and_validate_args(parser, parser.parse_args([*target, "-m", "get"]))


def test_a_refused_header_names_its_source_but_not_its_text(monkeypatch, tmp_path, capsys):
    assert "argument -H/--header: Invalid header" in refused(capsys, URL, "-H", "hunter2 x: y")
    file = tmp_path / "h"
    file.write_text("X-Ok: 1\nhunter2 x: y\n")
    file.chmod(0o600)
    from_file = refused(capsys, URL, "-H", f"@{file}")
    monkeypatch.setenv("PYWRKR_HEADERS", "X-Ok: 1\nhunter2 x: y")
    from_variable = refused(capsys, URL)
    for message in (from_file, from_variable):
        assert "line 2: Invalid header: a header name must be" in message
        assert "hunter2" not in message
    assert "PYWRKR_HEADERS" in from_variable


def test_a_negative_reconnect_delay_is_refused(capsys):
    message = refused(capsys, WS, "--ws-reconnect", "--ws-reconnect-delay", "-1")
    assert "--ws-reconnect-delay must be >= 0" in message
    assert parse(WS, "--ws-reconnect", "--ws-reconnect-delay", "0").websocket.reconnect_delay == 0


@pytest.mark.parametrize(
    ("step", "message"),
    [
        ({"path": "/", "method": "GE T"}, "step 2 'method' must be one word"),
        ({"path": "/", "method": ""}, "step 2 'method' must be one word"),
        ({"path": "/", "headers": {"a b": "x"}}, "'headers': a header name must be"),
        ({"path": "/", "headers": {"a": "x\ny"}}, "'headers': names and values may not contain"),
        ({"ws": WS, "headers": {"a b": "x"}}, "'headers': a header name must be"),
    ],
)
def test_a_scenario_step_follows_the_same_rule(step, message):
    with pytest.raises(ValueError) as error:
        parse_scenario({"steps": [{"path": "/"}, step]})
    assert message in str(error.value)


def test_a_templated_header_is_left_for_the_run():
    headers = {"X-${a}": "${b}", "X": "${b}"}
    scenario = parse_scenario({"steps": [{"path": "/", "headers": headers}]})
    assert scenario.steps[0].headers == headers


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"method": "GE T"}, "method from master must be one word"),
        ({"headers": {"a b": "x"}}, "headers from master: a header name must be"),
    ],
)
def test_a_worker_refuses_them_from_its_master(options, message):
    with pytest.raises(ValueError, match=message):
        check_worker_target(BenchmarkConfig(url=URL, **options))


@pytest.mark.parametrize("headers", [None, [("a", "b")], {"a": 1}, {1: "a"}])
def test_the_library_refuses_headers_of_another_type(headers):
    with pytest.raises(ValueError, match="headers"):
        pywrkr.run(URL, headers=headers)
